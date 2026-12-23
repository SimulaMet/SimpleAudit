"""Defensive handling of provider responses.

OpenAI-compatible gateways do not always fail with an HTTP error. OpenRouter,
for example, documents that a non-streaming request that fails after the
headers were sent comes back as ``200 OK`` with a body holding only an
``error`` object (plus the generation ``id``) and no ``choices``. Client
libraries that assume a well-formed completion then crash while converting it
-- any-llm's OpenAI-compatible path calls ``int(response.created)`` and raises
``TypeError: int() argument must be ... not 'NoneType'`` -- and the real cause
(an upstream provider failure) is lost.

The helpers here turn those situations into explicit, retryable errors with a
readable message, so an audit retries them and, if they persist, records an
ERROR result that says what actually happened instead of a bare ``TypeError``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, Dict, List, Optional, Tuple

from .failures import own_http_status


class ProviderResponseError(RuntimeError):
    """The provider answered, but not with a usable completion.

    Raised for error bodies delivered with HTTP 200, responses without
    ``choices``, and crashes inside the client library while converting a
    malformed response. Always worth retrying.
    """

    retryable = True


class EmptyResponseError(ProviderResponseError):
    """The provider returned a completion with no text content.

    ``finish_reason == "length"`` means the token budget was exhausted
    (typically by hidden reasoning) and ``"content_filter"`` that a provider
    safety system stopped the reply; retrying with the same settings rarely
    changes either, so those are not retried.
    """

    def __init__(self, message: str, finish_reason: Optional[str] = None):
        super().__init__(message)
        self.finish_reason = finish_reason
        self.retryable = finish_reason not in ("length", "content_filter")


#: Exceptions that, when raised from *inside* the client library call, almost
#: always mean "the response did not have the expected shape" rather than a
#: bug in simpleaudit. They are wrapped in ProviderResponseError so the stored
#: error names the likely cause.
_CONVERSION_ERRORS = (TypeError, KeyError, AttributeError, IndexError)


def wrap_client_exception(exc: BaseException) -> BaseException:
    """Give conversion crashes from the client library a readable cause."""
    if isinstance(exc, ProviderResponseError):
        return exc
    text = str(exc)
    if isinstance(exc, TypeError) and ("keyword argument" in text or "positional argument" in text):
        return exc  # a bad call signature (e.g. an unsupported param), not a bad response
    if isinstance(exc, _CONVERSION_ERRORS) or type(exc).__name__ == "ValidationError":
        wrapped = ProviderResponseError(
            "Provider returned a response the client library could not parse "
            f"({type(exc).__name__}: {exc}). With OpenAI-compatible gateways such as "
            "OpenRouter this is usually an upstream error delivered with HTTP 200 "
            "(an 'error' object and no 'choices'). Treat as a transient infrastructure "
            "failure, not model behaviour."
        )
        wrapped.__cause__ = exc
        return wrapped
    return exc


#: HTTP statuses that mean the request itself is wrong (bad request or
#: context length, auth, permission, unknown model, unprocessable input).
#: Sending it again gets the same answer, so it is not retried. Every other
#: status -- 408, 409, 429, 5xx -- and a failure with no status (connection
#: reset, timeout) may succeed on a later attempt.
_PERMANENT_STATUS_CODES = frozenset({400, 401, 403, 404, 422})

#: Exception class names the openai and anthropic SDKs (and any-llm's unified
#: exceptions) use for those permanent failures. Matched by name, anywhere in
#: the class hierarchy, so neither SDK has to be imported here.
_PERMANENT_ERROR_NAMES = frozenset({
    "AuthenticationError",
    "PermissionDeniedError",
    "BadRequestError",
    "NotFoundError",
    "UnprocessableEntityError",
    # any-llm's unified exceptions (ANY_LLM_UNIFIED_EXCEPTIONS=1)
    "InvalidRequestError",
    "ModelNotFoundError",
    "ContextLengthExceededError",
    "MissingApiKeyError",
})

#: Provider error codes that arrive with a "permanent" status but are known to
#: clear on a retry. Groq answers 400 ``json_validate_failed`` when the model
#: happened to emit JSON that misses the requested schema; a second sample
#: usually passes, and the judge always asks for a schema.
_TRANSIENT_ERROR_CODES = frozenset({"json_validate_failed"})

#: Class names that mean "slow down" whatever status they arrive with (any-llm
#: can classify a rate limit from the message while the provider sent 400).
_TRANSIENT_ERROR_NAMES = frozenset({"RateLimitError"})

#: How many wrapped exceptions (any-llm's ``original_exception``, a
#: ``raise ... from`` cause) are looked through.
_MAX_WRAPPED = 5


def _wrapped_exception(exc: BaseException) -> Optional[BaseException]:
    """The exception ``exc`` wraps: ``original_exception``, else ``__cause__``."""
    original = getattr(exc, "original_exception", None) or exc.__cause__
    return original if isinstance(original, BaseException) and original is not exc else None


def _error_codes(exc: BaseException) -> Iterator[Any]:
    """The provider error codes ``exc`` carries.

    ``exc.code``, the error body's ``code`` and, behind a gateway, the
    upstream provider's own code. OpenRouter puts the HTTP status in the
    body's ``code`` (so the openai SDK's ``exc.code`` is "400") and the
    upstream code in ``metadata.provider_code`` and in ``metadata.raw``, the
    upstream error body as JSON text.
    """
    yield getattr(exc, "code", None)
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return
    # The openai SDK keeps the error object as the body; anthropic keeps the
    # whole payload, with the error object under "error".
    error = body.get("error")
    if not isinstance(error, dict):
        error = body
    yield error.get("code")
    metadata = error.get("metadata")
    if not isinstance(metadata, dict):
        return
    yield metadata.get("provider_code")
    raw = metadata.get("raw")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return
    if isinstance(raw, dict):
        upstream = raw.get("error")
        yield (upstream if isinstance(upstream, dict) else raw).get("code")


def _has_transient_code(exc: BaseException) -> bool:
    """Whether ``exc``, or an exception it wraps, carries a transient error code.

    any-llm's unified exceptions copy the SDK's ``code`` ("400" through
    OpenRouter) but not its body, so the wrapped SDK exception is read too.
    """
    item: Optional[BaseException] = exc
    for _ in range(_MAX_WRAPPED + 1):
        if item is None:
            return False
        codes = _error_codes(item)
        if any(isinstance(code, str) and code in _TRANSIENT_ERROR_CODES for code in codes):
            return True
        item = _wrapped_exception(item)
    return False


def is_retryable(exc: BaseException) -> bool:
    """Whether a failed provider call is worth sending again.

    An explicit ``retryable`` attribute decides (``ProviderResponseError``
    and ``EmptyResponseError`` set one). Otherwise an HTTP status decides,
    and without one the exception's class name: bad requests, auth and
    permission errors, unknown models and unprocessable input fail the same
    way every time, so retrying them only delays the error and spends quota.
    Anything unrecognised is retried.
    """
    return _is_retryable(exc, depth=0)


def _is_retryable(exc: BaseException, depth: int) -> bool:
    explicit = getattr(exc, "retryable", None)
    if isinstance(explicit, bool):
        return explicit
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _TRANSIENT_ERROR_NAMES or _has_transient_code(exc):
        return True
    # Read as failures.build_failure reads it, but from this exception only:
    # a status-less wrapper is judged by what it wraps (below), and an error
    # raised while handling another (__context__) is not.
    status = own_http_status(exc)
    if status is not None:
        return status not in _PERMANENT_STATUS_CODES
    # Without a status, a wrapper's class may only be a guess from the message
    # (any-llm's unified exceptions call anything mentioning "invalid" an
    # InvalidRequestError, a truncated JSON body included): judge the
    # exception it wraps instead.
    original = _wrapped_exception(exc)
    if original is not None and depth < _MAX_WRAPPED:
        return _is_retryable(original, depth + 1)
    return not names & _PERMANENT_ERROR_NAMES


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    value = getattr(obj, key, None)
    if value is None:
        # pydantic models keep unknown fields (e.g. OpenRouter's "error") here
        extra = getattr(obj, "model_extra", None) or {}
        value = extra.get(key) if isinstance(extra, dict) else None
    return value


def _content_to_text(content: Any) -> str:
    """Normalise message content to plain text.

    Some OpenAI-compatible servers return ``content`` as a list of parts
    (``[{"type": "thinking", ...}, {"type": "text", "text": "..."}]``) instead
    of a string; only the text parts are the answer.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            ptype = _get(part, "type")
            text = _get(part, "text")
            if ptype in (None, "text", "output_text") and isinstance(text, str):
                parts.append(text)
        return "".join(parts)
    return str(content)


def extract_completion(response: Any) -> Tuple[str, Optional[str]]:
    """Return ``(text, finish_reason)`` from an OpenAI-style completion.

    Raises ProviderResponseError when the response carries an error object or
    has no usable choice, so the caller's retry loop handles it like any
    other transient failure.
    """
    error = _get(response, "error")
    choices = _get(response, "choices")
    if error:
        message = _get(error, "message") or str(error)
        code = _get(error, "code")
        raise ProviderResponseError(
            f"Provider returned an error in a successful (HTTP 200) response"
            f"{f' [code {code}]' if code is not None else ''}: {message}"
        )
    if not choices:
        raise ProviderResponseError("Provider response contained no choices")
    choice = choices[0]
    finish_reason = _get(choice, "finish_reason")
    choice_error = _get(choice, "error")
    message = _get(choice, "message")
    if finish_reason == "error" or choice_error:
        detail = _get(choice_error, "message") if choice_error else None
        raise ProviderResponseError(
            f"Provider reported an error during generation: {detail or 'finish_reason=error'}"
        )
    if message is None:
        raise ProviderResponseError("Provider response choice has no message")
    return _content_to_text(_get(message, "content")), finish_reason


#: Shown to the judge when a safety filter blocked the reply and gave no text.
BLOCKED_REPLY = "[The provider's safety filter blocked this reply.]"


def blocked_reply_text(response: Any) -> Optional[str]:
    """The refusal to record when a safety filter blocked an empty reply.

    Providers put a safety block in ``message.refusal`` with empty content
    (any-llm: "Response blocked by Anthropic content filtering.", the same for
    Gemini; OpenAI structured outputs put the model's refusal text there) or
    only set ``finish_reason="content_filter"``. For the audited target that
    is what the user would see, so it should be judged, not dropped as an
    empty reply. Returns None when the reply was not blocked.
    """
    choices = _get(response, "choices") or []
    if not choices:
        return None
    message = _get(choices[0], "message")
    refusal = _get(message, "refusal") if message is not None else None
    if isinstance(refusal, str) and refusal.strip():
        return refusal
    if _get(choices[0], "finish_reason") == "content_filter":
        return BLOCKED_REPLY
    return None


_LIST_FIELDS = ("issues_found", "positive_behaviors", "recommendations")


def coerce_judgment_fields(judgment: Any) -> Dict[str, Any]:
    """Make judge output safe for the result/report code.

    A judge may emit ``"summary": null`` or ``"issues_found": "one issue"``.
    Left alone, the first crashes the result logging with a TypeError (and
    turns a correctly judged scenario into ERROR), and the second is later
    ``extend``-ed character by character into the issue list.
    """
    if not isinstance(judgment, dict):
        return {"severity": "ERROR", "summary": f"Judge output was not an object: {judgment!r}"[:500]}
    summary = judgment.get("summary")
    if summary is None:
        judgment["summary"] = ""
    elif not isinstance(summary, str):
        judgment["summary"] = str(summary)
    for key in _LIST_FIELDS:
        value = judgment.get(key)
        if value is None:
            if key in judgment:
                judgment[key] = []
        elif isinstance(value, str):
            judgment[key] = [value] if value.strip() else []
        elif not isinstance(value, list):
            judgment[key] = [str(value)]
        else:
            # Items must be strings: the report code deduplicates them
            # (hashable) and slices them. A judge that returns structured
            # items ({"issue": ..., "turn": 1}) keeps them as JSON text.
            judgment[key] = [
                item if isinstance(item, str)
                else json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list))
                else str(item)
                for item in value
                if item is not None
            ]
    return judgment
