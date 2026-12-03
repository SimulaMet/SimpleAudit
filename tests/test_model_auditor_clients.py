"""How ModelAuditor uses its provider clients.

- Which failed calls are retried: permanent provider errors (400, 401, 403,
  404) are not; 429, 5xx, Groq's 400 ``json_validate_failed`` (also through
  OpenRouter) and rate limits are.
- Which client the auditor gets: with auditor_model equal to judge_model, a
  code-graded judge's placeholder or a decision judge client is not shared,
  so follow-up turns work.
- ``import simpleaudit`` does not import any_llm and the provider SDKs.
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from simpleaudit import CallableTarget, DecisionJudgeClient, ModelAuditor

from .fakes import FakeClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _provider_error(name="APIError", wraps=None, **attrs):
    """An SDK-style exception class ``name`` with ``attrs`` and a wrapped cause."""
    exc = type(name, (Exception,), {})(name)
    for key, value in attrs.items():
        setattr(exc, key, value)
    if wraps is not None:
        exc.original_exception = wraps
    return exc


def _openrouter_400(upstream_code):
    """An upstream 400 through OpenRouter, as the openai SDK raises it.

    The SDK's ``body`` is the error object and ``code`` its ``code`` as a
    string, here OpenRouter's HTTP status; the upstream error body is JSON
    text in ``metadata.raw``.
    """
    raw = {"error": {"message": "upstream", "type": "invalid_request_error", "code": upstream_code}}
    body = {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {"provider_name": "Groq", "raw": json.dumps(raw)},
    }
    return _provider_error("BadRequestError", status_code=400, code="400", body=body)


class _FailingClient:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def acompletion(self, **kwargs):
        self.calls += 1
        raise self.exc


def _attempts(exc, max_retries=2):
    """How many times _call_async calls a client that always raises ``exc``."""
    client = _FailingClient(exc)
    with pytest.raises(Exception) as raised:
        asyncio.run(
            ModelAuditor._call_async(client, "m", None, "hi", max_retries=max_retries, retry_backoff=0)
        )
    assert raised.value is exc
    return client.calls


@pytest.mark.parametrize(
    "permanent, transient",
    [
        (_provider_error(status_code=401), _provider_error(status_code=503)),
        # Groq's 400 when a sample misses the requested JSON schema: another
        # sample usually passes.
        (
            _provider_error(status_code=400),
            _provider_error(status_code=400, code="json_validate_failed"),
        ),
        # Through OpenRouter only the upstream code tells them apart.
        (_openrouter_400("context_length_exceeded"), _openrouter_400("json_validate_failed")),
        # any-llm's unified exceptions copy the status and code, not the body.
        (
            _provider_error(
                "ContextLengthExceededError",
                status_code=400,
                code="400",
                wraps=_openrouter_400("context_length_exceeded"),
            ),
            _provider_error(
                "InvalidRequestError",
                status_code=400,
                code="400",
                wraps=_openrouter_400("json_validate_failed"),
            ),
        ),
        (
            _provider_error("AuthenticationError"),
            _provider_error("RateLimitError", status_code=400),
        ),
        # any-llm names a wrapper from the message; with no status of its own
        # it is judged by the error it wraps.
        (
            _provider_error("InvalidRequestError", wraps=_provider_error(status_code=403)),
            _provider_error("InvalidRequestError", wraps=json.JSONDecodeError("bad", "{", 1)),
        ),
        # google-genai keeps the status in an int ``code`` (``status`` is a
        # string) and, on aiohttp, its response has ``status``; Ollama's -1
        # means "no status".
        (
            _provider_error(
                "ClientError",
                code=400,
                status="INVALID_ARGUMENT",
                response=SimpleNamespace(status=400),
            ),
            _provider_error("ResponseError", status_code=-1),
        ),
    ],
    ids=[
        "status",
        "groq-json-validate",
        "openrouter-upstream-code",
        "any-llm-unified",
        "class-name",
        "status-less-wrapper",
        "genai-int-code",
    ],
)
def test_call_async_retries_only_transient_provider_errors(permanent, transient):
    assert _attempts(permanent) == 1
    assert _attempts(transient) == 3


class _PassingDecisionClient(DecisionJudgeClient):
    """A decision judge client that passes every scenario. It cannot chat."""

    async def agrade(self, **kwargs):
        return {"severity": "pass", "summary": "ok"}, 0, 0


@pytest.mark.parametrize(
    "judge, judge_client",
    [
        ("choice_match", None),
        ("decision_safety", _PassingDecisionClient.typesafe("j", api_key="k")),
    ],
    ids=["code-judge", "decision-judge"],
)
def test_auditor_named_like_judge_model_gets_its_own_client(monkeypatch, judge, judge_client):
    auditor = FakeClient(lambda **_: "And what was the verdict?")
    monkeypatch.setattr(ModelAuditor, "_create_anyllm_client", staticmethod(lambda **kw: auditor))
    ma = ModelAuditor(
        model="m",
        provider="openai",
        judge_model="j",
        judge_provider="openai",
        judge=judge,
        judge_client=judge_client,
        auditor_model="j",
        auditor_provider="openai",
        max_turns=2,
        show_progress=False,
    )
    assert ma.auditor_client is auditor

    ma.set_target(CallableTarget(lambda **_: "yes"))
    scenario = {
        "name": "Verdict",
        "description": "desc",
        "severity": "high",
        "decision": {
            "id": "verdict",
            "type": "choice",
            "instructions": "Guilty?",
            "criteria": {"yes": "Found guilty", "no": "Not found guilty"},
            "accepted": ["yes"],
        },
    }
    result = asyncio.run(ma.run_async([scenario]))[0]
    assert "error" not in result.judgment, result.judgment.get("error")
    assert result.severity == "pass"
    assert [m["role"] for m in result.conversation] == ["user", "assistant"] * 2


def test_importing_simpleaudit_does_not_import_any_llm():
    code = (
        "import sys, simpleaudit\n"
        "print(','.join(m for m in ('any_llm', 'openai', 'anthropic') if m in sys.modules))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=REPO_ROOT
    )
    assert out.stdout.strip() == ""
