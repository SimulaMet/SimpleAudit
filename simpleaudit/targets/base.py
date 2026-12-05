"""
Core Target protocol and shared data types.

This module defines the contract the audit engine depends on. It imports
nothing from the rest of the package so that any target implementation
(model, HTTP app, callable, future agent runtime) can satisfy it without
circular imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Union, runtime_checkable


@dataclass
class TargetResponse:
    """Normalized result of sending a message to a target.

    ``input_tokens`` / ``output_tokens`` are ``None`` when the target does not
    report usage (e.g. a black-box HTTP app). Callers must treat ``None`` as
    "unknown", never as zero, so audit records do not fabricate token counts.
    """

    content: str
    raw: Any = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    # A decision model's full answer to the scenario's decision question
    # (choice, probabilities, confidence). None for every other target. The
    # auditor stores it beside the reply in the transcript.
    decision: Optional[Dict[str, Any]] = None
    # What an agent did while producing this reply, for targets that can see
    # it (an agent harness). JSON-serialisable dicts, in order:
    #   {"type": "tool_call", "name": str, "arguments": Any, "id": str}
    #   {"type": "tool_result", "name": str, "result": Any, "error": bool, "id": str}
    # ("id" is optional and pairs a result with its call). The auditor stores
    # a JSON-safe copy beside the reply and shows it to the judge only: the
    # probe model, provider APIs and the history passed to targets never
    # carry it. None means the target does not report its tool use; an empty
    # list means it does and called nothing on this turn (the retrieval
    # judges grade that turn as a skipped retrieval).
    tool_events: Optional[List[Dict[str, Any]]] = None
    # True when the system under test ended the conversation (an agent that
    # finished its episode). The auditor stops the turn loop after this reply
    # and judges the transcript so far.
    end_conversation: bool = False


@dataclass
class TargetContext:
    """Per-turn context passed to a target.

    Carries the audit correlation identifiers and (optionally) the W3C trace
    context so a target can propagate it to the system under test. All fields
    are optional so existing call sites that do not care about tracing can
    pass a bare context or ``None``.
    """

    audit_run_id: Optional[str] = None
    scenario_run_id: Optional[str] = None
    turn_id: Optional[str] = None
    # W3C trace-context headers to forward, e.g. {"traceparent": "00-...-...-01"}.
    trace_headers: Dict[str, str] = field(default_factory=dict)
    # Free-form extra metadata a target may use (e.g. custom correlation ids).
    extra: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Target(Protocol):
    """Anything the auditor can send a message to and get a response from.

    Implementations:
        - ``ModelTarget``    (LLM endpoint via AnyLLM)
        - ``HTTPAppTarget``  (external application over HTTP)
        - ``CallableTarget`` (in-process Python callable)
        - ``DecisionTarget`` (decision model over a System One endpoint)

    The signature mirrors the historical ``ModelAuditor._call_async`` inputs so
    that ``ModelTarget`` can delegate to the existing client path with no
    behavior change. New targets may ignore the model-specific keyword
    arguments (``response_format``, ``file_uri``, ``documents``) when they do
    not apply.

    A target that holds per-scenario state (an agent session, a sandbox) may
    also define ``async start_scenario(context)`` and ``async
    end_scenario(context)``. ``ModelAuditor.run_scenario`` awaits the first
    before turn 0. Once it has succeeded, the second runs after the last turn
    and the evidence resolver, before judging, and also when a turn fails or
    the run is cancelled. A ``start_scenario`` that raises cleans up after
    itself. The context carries ``scenario_run_id`` and
    ``extra["scenario_name"]``. Both hooks are optional and are not part of
    this protocol. ``SingleTurnAuditor`` does not call them.
    """

    async def send(
        self,
        *,
        system: Optional[str] = None,
        user: str,
        history: Optional[List[Dict[str, Any]]] = None,
        file_uri: Optional[Union[str, List[str]]] = None,
        documents: Optional[List[Union[str, Dict[str, Any]]]] = None,
        response_format: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        context: Optional[TargetContext] = None,
    ) -> TargetResponse:
        """Send one message and return the normalized response.

        ``history`` is the conversation so far. When ``ModelAuditor.run_scenario``
        calls ``send``, it ends with the current user turn (``user``), and its
        turns carry the engine's markers beside ``role`` and ``content``:
        ``documents`` and ``file_uri`` on the first user turn, ``decision`` on
        a decision model's replies. ``ModelTarget`` sends this history as the
        request. Other targets should send each turn once and leave the
        markers out; ``history_documents`` finds a scenario's documents.
        """
        ...


#: The engine's own keys beside ``role`` and ``content`` on history turns (see
#: ``Target.send``). None of them is input for the system under test, and
#: documents carry evaluation-only marks.
ENGINE_MARKERS = ("documents", "file_uri", "decision", "tool_events", "endpoint")


def plain_history(
    history: Optional[List[Dict[str, Any]]],
    keep: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """The history without the engine's markers (bar those in ``keep``), as a new list.

    Fields other than the markers stay.
    """
    drop = [k for k in ENGINE_MARKERS if k not in keep]
    return [{k: v for k, v in m.items() if k not in drop} for m in history or []]


def history_documents(
    history: Optional[List[Dict[str, Any]]],
) -> Optional[List[Union[str, Dict[str, Any]]]]:
    """A scenario's documents, which ``run_scenario`` carries on the history's first user turn."""
    return next((m["documents"] for m in history or [] if m.get("documents")), None)


def history_file_uri(history: Optional[List[Dict[str, Any]]]) -> Optional[Union[str, List[str]]]:
    """A scenario's attached files, which ``run_scenario`` carries on the history's first user turn."""
    return next((m["file_uri"] for m in history or [] if m.get("file_uri")), None)


def token_count(value: Any) -> Optional[int]:
    """A token count from a target's reply, or None when absent or not a number.

    Endpoints report usage in their own shapes ("12" as a string, a list
    instead of a dict); the engine adds these up, so a bad value must become
    None rather than turn a graded answer into an ERROR.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: Infinity
        return None
