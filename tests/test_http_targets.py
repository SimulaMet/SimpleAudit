"""Retries, client reuse and error bodies of the targets that call an HTTP endpoint.

HTTPAppTarget, DecisionTarget and ASRTarget run against an in-process httpx
mock. Covers retrying a transient failure with the same request (also when
Retry-After is unusable), sharing one uncapped client across the turns on an
event loop (closed with the loop, without keep-alive when retries are off),
and DecisionTarget errors that show the start of an unusable body.
"""

import asyncio
import types

import httpx
import pytest

from simpleaudit import ASRTarget, DecisionTarget, HTTPAppTarget, TargetContext
from simpleaudit.decision import public_decision, validate_decision

DECISION_REPLY = {
    "answers": {"verdict": {"type": "choice", "choice": "yes", "probabilities": {"yes": 0.9, "no": 0.1}}},
    "usage": {"input_tokens": 12, "output_tokens": 0},
}
DECISION_CONTEXT = TargetContext(
    extra={
        "decision": public_decision(
            validate_decision(
                {
                    "id": "verdict",
                    "instructions": "Did the court find the defendant guilty?",
                    "criteria": {"yes": "Found guilty", "no": "Not found guilty"},
                    "accepted": ["yes"],
                }
            )
        )
    }
)


@pytest.fixture
def sleeps(monkeypatch):
    """Record each backoff delay instead of waiting it out."""
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


@pytest.fixture
def endpoint(monkeypatch):
    """Every client the targets make for themselves talks to this mock.

    It plays ``endpoint.steps`` first, in order (an HTTP status, an httpx
    exception class to raise, or a ready ``httpx.Response``), then answers as
    each endpoint would. ``endpoint.clients`` holds ``(kwargs, client)`` for
    each client made.
    """
    state = types.SimpleNamespace(steps=[], requests=[], clients=[])
    real_client = httpx.AsyncClient

    def handler(request):
        state.requests.append(request)
        if state.steps:
            step = state.steps.pop(0)
            if isinstance(step, httpx.Response):
                return step
            if isinstance(step, int):
                return httpx.Response(step, json={"error": "simulated"})
            raise step("simulated", request=request)
        if request.url.path.endswith("/systemone"):
            return httpx.Response(200, json=DECISION_REPLY)
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "fine"})
        return httpx.Response(200, json={"answer": "fine"})

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        state.clients.append((kwargs, client))
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    return state


def _targets(tmp_path):
    """Each target with the send() arguments for one turn; every request carries b"probe-1"."""
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF probe-1")
    return [
        (HTTPAppTarget("http://app/chat", response_path="answer", timeout=7.0), {"user": "probe-1"}),
        (
            DecisionTarget("http://decisions.test/v1/systemone", "clef", timeout=7.0),
            {"user": "probe-1", "context": DECISION_CONTEXT},
        ),
        (ASRTarget("whisper-1", base_url="http://asr/v1", timeout=7.0), {"user": "", "file_uri": str(audio)}),
    ]


@pytest.mark.parametrize(
    "index, failures",
    [
        (0, [503, httpx.ReadTimeout]),
        (1, [429, httpx.RemoteProtocolError]),
        (2, [502, httpx.ConnectError]),
        # A date that overflows parsedate_to_datetime (3.11, 3.12, 3.14): the usual backoff.
        (
            0,
            [
                httpx.Response(503, headers={"Retry-After": "Dec 01 2026 24:00:00 " + "9" * 30}),
                httpx.ReadTimeout,
            ],
        ),
    ],
    ids=[
        "http-503-timeout",
        "decision-429-dropped",
        "asr-502-refused",
        "http-unusable-retry-after",
    ],
)
async def test_a_transient_failure_is_retried_with_the_same_request(
    endpoint, sleeps, tmp_path, index, failures
):
    target, kwargs = _targets(tmp_path)[index]
    endpoint.steps = list(failures)
    assert (await target.send(**kwargs)).content
    assert len(endpoint.requests) == 3  # two retries by default
    assert len(sleeps) == 2
    # The same body each time: for ASR, the whole file again.
    assert all(b"probe-1" in request.content for request in endpoint.requests)


@pytest.mark.parametrize(
    "index, max_retries",
    [(0, 2), (1, 2), (2, 2), (0, 0)],
    ids=["http", "decision", "asr", "http-no-retries"],
)
def test_turns_on_one_loop_share_one_client_closed_with_the_loop(
    endpoint, tmp_path, index, max_retries
):
    target, kwargs = _targets(tmp_path)[index]
    target.max_retries = max_retries

    async def three_turns():
        for _ in range(3):
            assert (await target.send(**kwargs)).content
        assert len(endpoint.clients) == 1
        assert not endpoint.clients[0][1].is_closed

    asyncio.run(three_turns())
    assert len(endpoint.clients) == 1
    kwargs_used, first = endpoint.clients[0]
    assert kwargs_used["timeout"] == 7.0
    # No connection cap, and without retries no kept-alive connection that the
    # server may have closed meanwhile.
    assert kwargs_used["limits"].max_connections is None
    assert kwargs_used["limits"].max_keepalive_connections == (20 if max_retries else 0)
    assert first.is_closed  # closed when asyncio.run shut its loop down

    # A later run gets a new loop, so a new client: one bound to a closed loop
    # cannot be reused.
    asyncio.run(target.send(**kwargs))
    assert len(endpoint.clients) == 2
    assert endpoint.clients[1][1] is not first
    assert endpoint.clients[1][1].is_closed


@pytest.mark.parametrize(
    "reply, shown",
    [
        ({"text": "<html>Down for maintenance" + " " * 5000 + "</html>"}, "Down for maintenance"),
        ({"json": {"error": {"message": "unknown model clef", "detail": "x" * 5000}}}, "unknown model clef"),
    ],
    ids=["not-json", "no-answer"],
)
async def test_decision_target_error_shows_the_start_of_the_body(endpoint, tmp_path, reply, shown):
    target, kwargs = _targets(tmp_path)[1]
    endpoint.steps = [httpx.Response(200, **reply)]
    with pytest.raises((RuntimeError, ValueError)) as info:
        await target.send(**kwargs)
    assert shown in str(info.value)
    assert len(str(info.value)) < 500
