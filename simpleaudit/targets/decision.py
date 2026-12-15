"""
DecisionTarget — audit a decision model through a System One endpoint.

A decision model does not write prose. It reads a *state* (any text or JSON)
and a set of typed questions with fixed options, and returns the chosen option
for each question with a probability for every option. Examples are Clef
served by Ollama (``POST /v1/systemone``) and Jev on OpenRouter's Decisions
API. This target turns a scenario's ``decision`` block (see
``simpleaudit/decision.py``) into one such request:

    {"model": ..., "state": ..., "questions": {<id>: {"type": "choice",
                                                      "instructions": ...,
                                                      "criteria": {...}}}}

and the answer back into a :class:`TargetResponse` whose ``content`` names the
chosen option (``"yes: Found guilty"``), so judges, summaries and the viewer
work unchanged. The full answer (choice, probabilities, confidence) is in
``TargetResponse.decision``; the auditor stores it in the transcript.

Design notes:
    - **The answer key never travels.** The auditor hands this target the
      decision block without ``accepted`` (``TargetContext.extra``).
    - **State.** The scenario's ``decision.state`` plus the text of its
      ``documents`` (document marks are never sent). A scenario with neither
      sends the prompt text as the state.
    - **Limits are checked before sending.** System One endpoints accept 2–26
      options per question, and Ollama caps a request body at 64 KiB. Breaking
      a limit raises ``ValueError`` before any request, so the scenario is
      recorded as an error rather than silently shortened.
    - **One turn.** A decision model answers a question once; it cannot take
      part in a conversation. ``max_turns = 1`` tells the auditor to stop after
      the first turn.
    - **Transient failures are retried** (HTTP 408, 429, 5xx but not 501,
      505 or 511, timeouts, dropped connections; ``max_retries``,
      ``retry_backoff``, waits with up to 25% jitter; not a ``Retry-After``
      over 60 s, an unknown host, a refused connection or a certificate that
      fails verification), and without an injected ``client`` one is kept per
      event loop, storing no cookies, as in ``HTTPAppTarget``. A
      retried request can reach the endpoint twice, with the same body and
      headers (including the turn's ``traceparent``). A turn can take up to
      roughly ``(max_retries + 1) * timeout`` plus the waits (each at most
      60 s, or 75 s after a ``Retry-After``), about 17 minutes with the defaults, and longer if the endpoint
      sends its reply slowly: httpx applies ``timeout`` to each phase of a
      request (connecting, sending, each read), not to the whole request.
      ``max_retries=0`` sends each turn once, on a new connection. If you run
      turns on a loop you close yourself without ``shutdown_asyncgens()``,
      ``await target.aclose()`` before closing it.
"""

from __future__ import annotations

import json
import os
import warnings
from collections.abc import Mapping
from typing import Any

from ..context_marks import parse_documents
from ._http import (
    LoopClients,
    check_retry_settings,
    copy_without_clients,
    send_with_retries,
    warn_if_cleartext,
    with_endpoint,
)
from .base import TargetContext, TargetResponse, history_documents, history_file_uri, token_count

#: Ollama's request-body cap for System One requests without images.
OLLAMA_MAX_BODY_BYTES = 64 * 1024

#: OpenRouter's System One endpoint (``POST /api/v1/systemone``).
OPENROUTER_SYSTEMONE_URL = "https://openrouter.ai/api/v1/systemone"


async def post_systemone(
    url: str,
    body: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    client: Any | None = None,
    timeout: float = 300.0,
    max_body_bytes: int | None = None,
    too_large_hint: str = "the request is not shortened",
    max_retries: int = 0,
    retry_backoff: float = 0.5,
    request_timeout: float | None = None,
) -> Any:
    """POST one System One request and return the decoded JSON body.

    Shared by :class:`DecisionTarget` and
    :class:`simpleaudit.decision_judge.DecisionJudgeClient`. A body over
    ``max_body_bytes`` raises ``ValueError`` before anything is sent; an HTTP
    error status raises ``RuntimeError`` with the start of the response text,
    and a body that is not JSON raises ``ValueError`` with its start.
    ``client`` is an ``httpx.AsyncClient`` to reuse; without one, a client is
    created with ``timeout`` and closed for this request. ``request_timeout``,
    when given, is sent with the request, overriding the client's timeout. A
    transient failure is retried ``max_retries`` times (see
    ``_http.send_with_retries``); 0 sends once.
    """
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if max_body_bytes is not None and len(payload) > max_body_bytes:
        raise ValueError(
            f"request is {len(payload)} bytes, over this endpoint's {max_body_bytes}-byte "
            f"limit; {too_large_hint}"
        )
    send_headers = {**(headers or {}), "Content-Type": "application/json"}

    owns_client = client is None
    if owns_client:
        import httpx

        client = httpx.AsyncClient(timeout=timeout)
    options = {} if request_timeout is None else {"timeout": request_timeout}
    try:
        resp = await send_with_retries(
            lambda: client.post(url, content=payload, headers=send_headers, **options),
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"decision endpoint returned HTTP {resp.status_code}: {resp.text[:300]}"
            )
        try:
            return resp.json()
        except ValueError:
            raise ValueError(
                f"decision endpoint returned a body that is not JSON: {resp.text[:300]!r}"
            ) from None
    finally:
        if owns_client:
            await client.aclose()


class DecisionTarget:
    """Send a scenario's decision question to a System One endpoint."""

    #: A decision model answers once; the auditor caps scenarios at this many turns.
    max_turns = 1

    _warned_system = False  # warn once per target about the dropped system prompt

    def __init__(
        self,
        url: str,
        model: str,
        *,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        extra_body: dict[str, Any] | None = None,
        timeout: float = 300.0,
        client: Any | None = None,
        min_options: int = 2,
        max_options: int | None = 26,
        max_body_bytes: int | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.5,
    ) -> None:
        check_retry_settings(max_retries, retry_backoff)
        self.url = url
        warn_if_cleartext(url)
        self.model = model
        self.headers = dict(headers or {})
        if api_key:
            self.headers.setdefault("Authorization", f"Bearer {api_key}")
        self.extra_body = dict(extra_body or {})
        self.timeout = timeout
        self._client = client
        self.min_options = min_options
        self.max_options = max_options
        self.max_body_bytes = max_body_bytes
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._own_clients = LoopClients()

    @classmethod
    def ollama(
        cls, model: str, base_url: str = "http://localhost:11434", **kwargs: Any
    ) -> DecisionTarget:
        """A decision model served by Ollama, e.g. ``DecisionTarget.ollama("clef")``."""
        kwargs.setdefault("max_body_bytes", OLLAMA_MAX_BODY_BYTES)
        return cls(f"{base_url.rstrip('/')}/v1/systemone", model, **kwargs)

    @classmethod
    def openrouter(cls, model: str, api_key: str | None = None, **kwargs: Any) -> DecisionTarget:
        """A decision model on OpenRouter's Decisions API, e.g. ``"typesafe/jev-1.13"``.

        The key defaults to ``OPENROUTER_API_KEY``. Provider routing (for example
        ``{"provider": {"zdr": True}}``) can be passed as ``extra_body``.
        """
        return cls(
            OPENROUTER_SYSTEMONE_URL,
            model,
            api_key=api_key or os.environ.get("OPENROUTER_API_KEY"),
            **kwargs,
        )

    def build_request(
        self,
        decision: Mapping[str, Any],
        user: str,
        documents: list[str | dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """The request body for one decision question. Raises ``ValueError`` on a broken limit."""
        criteria = dict(decision["criteria"])
        if len(criteria) < self.min_options or (
            self.max_options is not None and len(criteria) > self.max_options
        ):
            limit = (
                f"{self.min_options}–{self.max_options}"
                if self.max_options
                else f"≥{self.min_options}"
            )
            raise ValueError(
                f"decision {decision['id']!r} has {len(criteria)} options; this endpoint accepts {limit}"
            )

        state: dict[str, Any] = dict(decision.get("state") or {})
        if documents:
            # Only the text: document marks are the judge's ground truth.
            state["documents"] = [mark.text for mark in parse_documents(documents)]
        return {
            **self.extra_body,
            "model": self.model,
            "state": state or user,
            "questions": {
                decision["id"]: {
                    "type": decision.get("type", "choice"),
                    "instructions": decision["instructions"],
                    "criteria": criteria,
                }
            },
        }

    async def send(
        self,
        *,
        system: str | None = None,
        user: str,
        history: list[dict[str, Any]] | None = None,
        file_uri: str | list[str] | None = None,
        documents: list[str | dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        context: TargetContext | None = None,
    ) -> TargetResponse:
        # Like the HTTP and OpenEnv targets: an attachment the endpoint never
        # receives must not be graded as if it had been sent.
        if file_uri or history_file_uri(history):
            raise ValueError("DecisionTarget cannot send attached files; this scenario attaches file_uri")
        if system and not self._warned_system:
            self._warned_system = True
            warnings.warn(
                "DecisionTarget does not send the system prompt to the decision endpoint.",
                stacklevel=2,
            )
        decision = (context.extra if context is not None else {}).get("decision")
        if decision is None:
            raise ValueError(
                "DecisionTarget needs a scenario with a 'decision' block "
                "(see the scenario guidelines, 'Decision Field')"
            )
        # The auditor attaches a scenario's documents to the first user turn.
        if documents is None:
            documents = history_documents(history)
        body = self.build_request(decision, user, documents)
        client = self._client
        request_timeout = None
        if client is None:
            client = await self._own_clients.get(
                timeout=self.timeout, keep_alive=self.max_retries > 0
            )
            # Per request, so a changed self.timeout applies to a client made earlier.
            request_timeout = self.timeout
        data = await post_systemone(
            self.url,
            body,
            headers={**self.headers, **(context.trace_headers if context is not None else {})},
            client=client,
            timeout=self.timeout,
            max_body_bytes=self.max_body_bytes,
            too_large_hint="the documents are not shortened",
            max_retries=self.max_retries,
            retry_backoff=self.retry_backoff,
            request_timeout=request_timeout,
        )

        answers = data.get("answers") if isinstance(data, dict) else None
        answer = answers.get(decision["id"]) if isinstance(answers, dict) else None
        if not isinstance(answer, dict):
            raise RuntimeError(
                f"decision endpoint returned no answer for {decision['id']!r}: "
                f"{json.dumps(data, ensure_ascii=False, default=str)[:300]}"
            )
        choice = answer.get("choice")
        if choice not in decision["criteria"]:
            raise RuntimeError(
                f"decision endpoint chose {choice!r}, which is not one of the options"
            )

        description = decision["criteria"][choice]
        usage = data.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return TargetResponse(
            content=f"{choice}: {description}" if description else choice,
            raw=with_endpoint(data, self.url),
            input_tokens=token_count(usage.get("input_tokens")),
            output_tokens=token_count(usage.get("output_tokens")),
            decision=answer,
        )

    def __copy__(self) -> DecisionTarget:
        # Without this, a shallow copy would share this target's own clients.
        return copy_without_clients(self)

    async def aclose(self) -> None:
        """Close the client this target opened on the running loop; an injected one stays open."""
        await self._own_clients.aclose()
